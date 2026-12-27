import {AfterDetails} from "./AfterDetails";
import type {ReactNode} from "react";
import {colorName,partition,skuKey,styleKey,type Data,type Listing} from "./model";
import {returnStats} from "./returnStats";
import "./performance.css";

type Props={renderHero?:(list:Listing[])=>ReactNode;data:Data;scope:Listing[];days:string[];expanded:boolean;open?:()=>void};
export function AfterSales({data,scope,days,expanded,open,renderHero}:Props){
  const keys=new Set(scope.map(skuKey)), dates=new Set(days);
  const sales=data.rows.filter(r=>keys.has(skuKey(r))&&dates.has(r.day)&&r.after_order);
  const all=returnStats(sales);
  const hasParis=scope.some(r=>r.platform==="paris");
  const parisOnly=hasParis&&scope.every(r=>r.platform==="paris");
  const ml=returnStats(sales.filter(r=>r.platform==="ml"));
  const incidents=data.rows.filter(r=>keys.has(skuKey(r))&&dates.has(r.day)&&(r.incident_order||r.after_order));
  const label=all.mlOnly?"仅 ML ":all.excluded&&!all.base?"暂无统计 · ":"";
  const issues=[...new Set(sales.filter(r=>r.coverage_issue).map(r=>r.account+" · "+r.coverage_issue))];
  const clean=(s:string)=>s.replace(/[*]$/,"");
  if(!expanded)return <button className="pp-after-link" onClick={open}>
    <strong>{label}售后</strong><span>{all.after==="—"?(sales.length?"记录待补齐":"暂无可统计订单"):
      clean(all.after)+" 单 · 售后率 "+clean(all.afterRate)+(all.partial?" · 数据未齐":"")}</span><b>查看售后 ›</b></button>;
  const shops=partition(scope,l=>l.account);
  const groups=new Map(partition(scope,styleKey));
  const styles=partition(sales,styleKey).sort((a,b)=>returnStats(b[1]).afterCount-returnStats(a[1]).afterCount);
  function line(key:string,name:ReactNode,rows:Data["rows"]){
    const s=returnStats(rows);
    const logistics=returnStats(rows.filter(row=>row.platform==="ml"));
    return <tr key={key}><td>{name}{(s.partial||logistics.returnPartial)&&s.base>0&&<small>{s.partial?"数据未齐":"退货待核对"}</small>}</td><td>{s.base||(s.excluded?"未同步":0)}</td>
      <td>{clean(s.after)}</td><td>{clean(s.afterRate)}</td><td>{clean(s.requested)} / {clean(s.requestRate)}</td>
      {!parisOnly&&<><td>{clean(logistics.shipped)} / {clean(logistics.shippingRate)}</td>
      <td>{clean(logistics.returned)} / {clean(logistics.rate)}</td>
      <td>{clean(logistics.quantity)}</td><td>{clean(s.claims)}</td><td>{clean(s.refunds)}</td></>}</tr>;
  }
  const head=(name:string)=><thead><tr><th>{name}</th><th>统计订单</th><th>售后单</th><th>售后率</th>
    <th>申请单 / 申请率</th>{!parisOnly&&<><th>ML 寄出单 / 实际退货率</th><th>ML 退回单 / 已退回率</th><th>ML 退回件数</th><th>ML 投诉单</th><th>ML 退款单</th></>}</tr></thead>;
  return <section className="pp-after">
    <h2>{label}商品售后 <span className="af-base">统计订单 {all.base||(all.excluded?"—":0)} 单</span></h2>
    <div className="pp-after-total">
      <div>商品售后率<b>{clean(all.afterRate)}</b>{clean(all.after)} 单</div>
      <div>退货申请率<b>{clean(all.requestRate)}</b>{clean(all.requested)} 单</div>
      {parisOnly?<div>申请涉及商品行<b>{sales.filter(r=>!r.after_unavailable&&r.after_events?.some(e=>e.logistics.includes("requested")||e.logistics.includes("arrived"))).length || (all.partial||!all.base?"—":0)}</b>行</div>:<div>{hasParis?"ML 实际退货率":"实际退货率"}<b>{clean(ml.shippingRate)}</b>{clean(ml.shipped)} 单</div>}
    </div>
    {hasParis&&<p>Paris 按订单统计退货申请，同一订单多行只算一单。寄出和到仓数量暂不可核实。</p>}
    {!parisOnly&&<details className="af-stages">
      <summary>ML 退货进度 · 已退回 {clean(ml.returned)} 单</summary>
      <ol>{[
        ["已申请",ml.requested,ml.requestRate,"含已生成面单及后来撤销的申请"],
        ["已寄出",ml.shipped,ml.shippingRate,"含在途和已退回，不含仅生成面单"],
        ["已退回",ml.returned,ml.rate,"ML 已签收"],
      ].map(([name,n,rate,note])=><li key={name}><strong>{name} {clean(n!)} 单 · {clean(rate!)}</strong><small>{note}</small></li>)}</ol>
      <p>按 ML 的 {ml.base} 笔订单累计，后一步包含在前一步内，不能相加。未核实的进度不计入对应阶段。</p>
    </details>}
    {(all.partial||ml.returnPartial||issues.length>0)&&<details className="af-coverage"><summary>数据未齐 · {all.excluded>0?"已排除 "+all.excluded+" 单":"仅统计已记录数据"} · 查看原因</summary>
      {issues.map(x=><p key={x}>{x}</p>)}<p>— 表示无法核实。明细不完整的退货仍需核对。</p></details>}
    <AfterDetails key={days.join()+shops.map(([k])=>k).join()} rows={incidents}/>
    <h2>按店铺查看</h2>
    <div className="pp-scroll"><table>{head("店铺")}<tbody>
      {shops.map(([key,ls])=>line(key,(ls[0]!.platform==="ml"?"ML":"Paris")+" · "+key,sales.filter(r=>r.account===key)))}
    </tbody></table></div>
    <p>按下单日统计。ML 统计投诉、退款和退回，Paris 统计退货申请。同一订单多次售后只算一次。各项比率按对应范围内的订单数计算，包含因商品售后关闭的订单，排除单独取消、物流异常和原因待核对的订单。</p>
    {!!styles.length&&<><h2>按款式查看</h2><div className="pp-scroll"><table>{head("款式 / 颜色")}<tbody>
      {styles.map(([key,ls])=>line(key,<span className="pp-after-style">{renderHero?.(groups.get(key)??[])}{colorName(ls[0]!)}</span>,ls))}
    </tbody></table></div></>}
  </section>;
}
